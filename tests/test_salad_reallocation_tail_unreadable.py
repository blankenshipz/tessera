"""ADR 0264: a Salad non-zero exit whose log tail could not be read is classified from the
guardian's other recorded evidence. With move evidence it is retryable infrastructure
(``infra_salad_reallocated``); without any, it stays the stage's permanent exit; a readable tail
naming the stage's own failure stays permanent whatever moved.

Fakes only: the provider's ``observe`` over a stub row, and the Salad campaign world."""

from __future__ import annotations

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_salad_interruption_retry import CUSTODY_BEGAN, FINAL, interrupted, world_for
from test_salad_moved_runtime_exit import observe, permanent, retryable, status_line, tail
from test_salad_provider_read_failure_exit import READ_FAILED
from test_salad_provider_read_failure_exit import observe as observe_read_failed

from tessera_control.campaign_infra_retry import (
    INFRA_SALAD_PROVIDER_READ_FAILED,
    INFRA_SALAD_REALLOCATED,
    infra_attempts,
)
from tessera_control.campaign_provider_salad import (
    MOVE_EVIDENCE,
    RUNTIME_EXIT_SIGNAL,
    TAIL_UNREADABLE_SIGNAL,
    _move_evidence,
)
from tessera_control.salad_container_log import unavailable

PROVIDER_EVENTS = ["instance_allocated", "image_pull", "instance_exited", "other"]


def start_events(machines):
    return dict(outcome="read", events=PROVIDER_EVENTS, exit_codes=[1], machines=machines)


# The canary shape: the exit watch stopped the frame (container_exited_nonzero, stop-only
# recovery), not an allocation change; the allocation had moved (two machines); custody had
# begun; the guardian's one log read failed.
CANARY = dict(
    FINAL,
    reason="container_exited_nonzero",
    allocation_uncertain=False,
    start_events=start_events(2),
    container_log=unavailable("read_failed"),
)
CANARY_RECEIPT = dict(CUSTODY_BEGAN, guardian_stop_cause="container_exited_nonzero")
# The learning-rate shape: one machine, the guardian's own move record, and a readable tail whose
# runtime status line names the custody refusal.
CUSTODY_TAIL = tail(status_line("custody"))
LR = dict(FINAL, start_events=start_events(1), container_log=CUSTODY_TAIL)
# One machine, no move evidence of any kind, tail unreadable.
NO_MOVE = dict(CANARY, start_events=start_events(1))


def test_the_canary_shape_is_retryable_reallocation():
    observation = observe(CANARY, CANARY_RECEIPT)
    assert retryable(observation)
    assert observation.detail.startswith(
        f"{INFRA_SALAD_REALLOCATED}: signal={TAIL_UNREADABLE_SIGNAL};"
    )
    assert "read_failed" in observation.detail and "move evidence machines" in observation.detail


def test_the_learning_rate_shape_stays_retryable_reallocation():
    observation = observe(LR, CUSTODY_BEGAN)
    assert retryable(observation)
    assert f"signal={RUNTIME_EXIT_SIGNAL};" in observation.detail


@pytest.mark.parametrize(
    "log", [unavailable(r) for r in ("read_failed", "not_read", "log_quota_exhausted")] + [None]
)
def test_one_machine_with_no_move_evidence_and_an_unreadable_tail_stays_permanent(log):
    final = {k: v for k, v in NO_MOVE.items() if k != "container_log"}
    if log is not None:
        final["container_log"] = log
    assert permanent(observe(final, CANARY_RECEIPT))


@pytest.mark.parametrize(
    ("change", "token"),
    [
        (dict(reason="allocation_changed"), "allocation_changed"),
        (dict(start_events=start_events(3)), "machines"),
        (dict(reason="allocation_changed", allocation_uncertain=True), "move_record"),
    ],
)
def test_each_move_evidence_makes_an_unreadable_tail_retryable(change, token):
    final = dict(NO_MOVE, **change)
    assert _move_evidence(final) == token and token in MOVE_EVIDENCE
    observation = observe(final, CANARY_RECEIPT)
    assert retryable(observation) and f"move evidence {token}" in observation.detail


def test_an_uncertain_allocation_alone_is_not_move_evidence():
    # The executor's projection defaults a missing flag to True: an unclean final, not a move.
    final = dict(NO_MOVE, allocation_uncertain=True)
    assert _move_evidence(final) is None and permanent(observe(final, CANARY_RECEIPT))


def test_a_readable_tail_keeps_the_strict_move_record_rule():
    # ADR 0224 unchanged: a custody line on two machines without the guardian's move record.
    final = dict(CANARY, container_log=CUSTODY_TAIL)
    assert permanent(observe(final, CANARY_RECEIPT))
    # Custody never began, no tail, two machines, no move record: the ADR 0264 branch.
    assert retryable(
        observe(dict(CANARY, container_log=None), dict(CUSTODY_BEGAN, custody_work_begun=False))
    )


def test_a_read_failure_exit_on_two_machines_keeps_its_own_class():
    # ADR 0227 unchanged: the wider move evidence never pre-empts a readable-tail rule.
    final = dict(
        READ_FAILED,
        start_events=start_events(2),
        container_log=tail(status_line("input_fetch", step="chunk")),
    )
    assert observe_read_failed(final).failure_class == INFRA_SALAD_PROVIDER_READ_FAILED


def test_move_evidence_reads_only_the_guardians_final():
    # A receipt naming an allocation change is not the guardian's record.
    receipt = dict(CANARY_RECEIPT, guardian_stop_cause="allocation_changed")
    assert permanent(observe(NO_MOVE, receipt))
    # A system-events read that is not a ``read`` says nothing about machines.
    unread = dict(start_events(2), outcome="empty")
    assert _move_evidence(dict(NO_MOVE, start_events=unread)) is None


@pytest.mark.parametrize("reason", ["entry", "entry_timeout", "manifest", "install", "argv"])
def test_a_readable_tail_naming_the_stages_own_failure_stays_permanent(reason):
    final = dict(CANARY, container_log=tail(status_line(reason, exit_code=1)))
    assert permanent(observe(final, CANARY_RECEIPT))


def test_a_readable_tail_without_a_status_line_is_not_unreadable():
    final = dict(CANARY, container_log=tail("Traceback (most recent call last):", "boom"))
    assert permanent(observe(final, CANARY_RECEIPT))


def test_an_empty_tail_counts_as_unreadable():
    observation = observe(dict(CANARY, container_log=tail()), CANARY_RECEIPT)
    assert retryable(observation) and "(empty)" in observation.detail


# -- end to end: the infra retry bound still caps the attempts ---------------------------------


def test_the_canary_shape_spends_one_infra_retry(tmp_path):
    world = world_for(tmp_path, infra=1)
    interrupted(world, final=CANARY)
    world.tick_until(lambda: len(world.env.query("SELECT 1 FROM campaign_stage_attempts")) == 2)
    first = world.env.query(
        "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND attempt=1",
        world.campaign_id,
    )[0]
    assert (first["status"], first["failure_class"]) == (
        "failed_transient",
        INFRA_SALAD_REALLOCATED,
    )
    assert TAIL_UNREADABLE_SIGNAL in first["failure_detail"]
    # Settled like every provider-moved attempt: the guardian's estimate (3.5) rounded up,
    # within the hold, provisional (ADR 0224), not the whole hold.
    assert (first["settled_cents"], first["settlement_basis"]) == (4, "guardian_bounded_hold")
    assert infra_attempts(world.env.query("SELECT * FROM campaign_stage_attempts")) == 1


def test_with_no_infra_retry_left_the_canary_shape_fails_as_infrastructure(tmp_path):
    world = world_for(tmp_path, infra=0)
    interrupted(world, final=CANARY)
    world.tick_until(lambda: world.status() == "failed")
    attempt = world.attempt()
    assert (attempt["status"], attempt["failure_class"]) == (
        "failed_permanent",
        INFRA_SALAD_REALLOCATED,
    )
    assert len(world.env.query("SELECT 1 FROM campaign_stage_attempts")) == 1
